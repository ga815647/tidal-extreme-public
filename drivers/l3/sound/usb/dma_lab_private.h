// SPDX-License-Identifier: GPL-2.0
/* Private fixture header, compiled only into this disposable x86-64 guest. */
#ifndef NUC_DMA_LAB_PRIVATE_H
#define NUC_DMA_LAB_PRIVATE_H
#include <linux/ioctl.h>
#include <linux/types.h>
struct nuc_dma_lab_request {
	__u32 version;
	__s32 memfd;
	__u64 offset;
	__u32 bytes;
	__u32 reserved;
};
#define NUC_DMA_LAB_BIND1 _IOW('A', 0xfe, struct nuc_dma_lab_request)
#endif
