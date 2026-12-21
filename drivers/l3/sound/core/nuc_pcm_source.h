/* SPDX-License-Identifier: GPL-2.0 WITH Linux-syscall-note */
#ifndef NUC_PCM_SOURCE_H
#define NUC_PCM_SOURCE_H
#include <linux/ioctl.h>
#include <linux/types.h>

struct nuc_pcm_source_bind {
	__u32 flags;
	__s32 source_fd;
	__u64 offset_bytes;
	__u64 length_bytes;
};

struct nuc_pcm_source_status {
	__u64 submitted_bytes;
	__u64 completed_prefix_bytes;
	__s32 error;
	__u32 flags;
};

#define NUC_PCM_SOURCE_COMPLETE 1u
#define NUC_PCM_SOURCE_UNCERTAIN 2u
#define NUC_PCM_SOURCE_QUIESCED 4u
#define NUC_PCM_SOURCE_BIND _IOW('A', 0xfc, struct nuc_pcm_source_bind)
#define NUC_PCM_SOURCE_STATUS _IOR('A', 0xfd, struct nuc_pcm_source_status)
#define NUC_PCM_SOURCE_QUIESCE _IO('A', 0xfe)
#define NUC_PCM_SOURCE_NOTIFY _IOW('A', 0xff, __s32)
#endif
