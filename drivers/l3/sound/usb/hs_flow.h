/* SPDX-License-Identifier: GPL-2.0 */
/* One OUT and one explicit feedback IN. Caller serializes in ns. */
#ifndef HS_FLOW_H
#define HS_FLOW_H

#define HS_WINDOW 65536U
#define HS_STEP 49152U
#define HS_TTL 16000000ULL
#define HS_SLOTS 2U

struct hs_flow {
	u64 gen, valid_ns, progress_ns, tag[HS_SLOTS];
	u64 observed_ns, stopped_ns, last_receipt_ns;
	u32 len[HS_SLOTS], issued[HS_SLOTS], seq, nominal, q, phase, accepted;
	u32 sent[HS_SLOTS], receipts[HS_SLOTS], peak[HS_SLOTS];
	u32 bytes, prefix, submitted, opened, pending, completed, gave, callbacks;
	int error;
	bool started, stopped, launched, unresolved, quiescing;
};

enum hs_action { HS_BAD, HS_RETURN, HS_MORE };

static inline bool hs_target(bool same_device, u32 dci)
{
	return same_device && (dci == 2 || dci == 3);
}

static inline bool hs_enable(struct hs_flow *s, u64 gen, u32 rate, u64 bytes)
{
	switch (rate) {
	case 44100:
	case 48000:
	case 88200:
	case 96000:
	case 176400:
	case 192000:
		break;
	default:
		return false;
	}
	if (s->gen || !gen || gen >> 32 || !bytes || bytes >> 32 || (bytes & 7))
		return false;
	s->bytes = bytes;
	s->gen = gen;
	s->q = s->nominal = (rate * 1024 + 62) / 125;
	return true;
}

static inline void hs_start(struct hs_flow *s, u64 now)
{
	if (!s->started && !s->stopped) {
		s->started = true;
		s->observed_ns = s->valid_ns = s->progress_ns = now;
	}
}

/* Compare the recorded identity with the actual issuance for this slot.
 * A completed ordinal can never authorize a subsequent use of that slot.
 */
static inline bool hs_identity(const struct hs_flow *s, u32 u, u64 tag)
{
	return u < HS_SLOTS && (s->pending & (1U << u)) &&
		!(s->gave & (1U << u)) && s->tag[u] == tag &&
		(tag >> 32) == s->gen && (u32)tag == s->issued[u] &&
		s->issued[u] && s->issued[u] <= s->seq;
}

static inline bool hs_partition_valid(const struct hs_flow *s)
{
	return (s->pending | s->completed) == s->opened &&
		!(s->pending & s->completed) && !(s->opened >> HS_SLOTS);
}

static inline bool hs_identities_known(const struct hs_flow *s)
{
	u32 u;

	if (!hs_partition_valid(s))
		return false;
	for (u = 0; u < HS_SLOTS; u++)
		if ((s->pending & (1U << u)) && !hs_identity(s, u, s->tag[u]))
			return false;
	return true;
}

static inline bool hs_match(const struct hs_flow *s, u32 u, u64 tag)
{
	/* Exactly one OUT and one IN. The event authenticates its own
	 * pending slot, so only a pending peer still needs its tag checked.
	 */
	u32 peer = u ^ 1U;

	_Static_assert(HS_SLOTS == 2, "one OUT and one IN");
	if (!s->launched || !hs_identity(s, u, tag) || !hs_partition_valid(s))
		return false;
	return !(s->pending & (1U << peer)) || hs_identity(s, peer, s->tag[peer]);
}

static inline void hs_stop(struct hs_flow *s, int reason)
{
	if (!s->stopped) {
		s->stopped = true;
		s->stopped_ns = s->observed_ns;
		if ((s->opened && !s->launched) || !hs_identities_known(s))
			s->unresolved = true;
	}
	if (!s->error)
		s->error = reason;
}

/* A later matching receipt can be counted, but cannot restore certainty. */
static inline void hs_unresolved(struct hs_flow *s, int reason)
{
	s->unresolved = true;
	hs_stop(s, reason);
}

static inline bool hs_drained(const struct hs_flow *s)
{
	return s->stopped && !s->unresolved && !s->pending &&
		s->completed == s->opened && s->gave == s->opened &&
		s->callbacks == s->opened;
}

/* Pending identities share a single deadline from the first stop. Once
 * the last transfer finishes, outstanding returns and callbacks get one
 * interval of their own. Zero time left is never permission to release.
 */
static inline u64 hs_remaining(const struct hs_flow *s, u64 gen, u64 now)
{
	u64 age;

	if (gen != s->gen || !s->stopped || !s->launched || s->unresolved ||
	    now < s->observed_ns || hs_drained(s) || !hs_identities_known(s))
		return 0;
	age = now - (s->pending ? s->stopped_ns : s->last_receipt_ns);
	return age < HS_TTL ? HS_TTL - age : 0;
}

static inline bool hs_expire(struct hs_flow *s, u64 now)
{
	if (now < s->observed_ns) {
		hs_unresolved(s, -ESTALE);
		return true;
	}
	s->observed_ns = now;
	if (s->stopped) {
		if (!s->unresolved && !hs_drained(s) && !hs_remaining(s, s->gen, now))
			hs_unresolved(s, -ETIMEDOUT);
	} else if (s->started && (now - s->valid_ns >= HS_TTL ||
				 now - s->progress_ns >= HS_TTL)) {
		if (s->opened)
			hs_unresolved(s, -ETIMEDOUT);
		else
			hs_stop(s, -ETIMEDOUT);
	}
	return s->stopped;
}

static inline void hs_close(struct hs_flow *s, u64 now)
{
	if (!hs_expire(s, now))
		hs_stop(s, -ECANCELED);
}

static inline void hs_quiesce(struct hs_flow *s, u64 now)
{
	if (!hs_expire(s, now)) {
		s->quiescing = true;
		hs_stop(s, 0);
	}
}

/* The stop marker never moves. Only a clean pause can additionally credit
 * the one OUT already in flight, after its ED and both endpoint barriers.
 */
static inline u32 hs_position(const struct hs_flow *s)
{
	return s->quiescing && !s->error && hs_drained(s) ? s->submitted : s->prefix;
}

/* A prepared first TD stays software-owned until both endpoints are
 * ready. Count only publications, including the pair released at start.
 */
static inline void hs_account(struct hs_flow *s, u32 u)
{
	u32 depth = ++s->sent[u] - s->receipts[u];

	if (depth > s->peak[u])
		s->peak[u] = depth;
	if (!u) {
		s->phase = (s->phase + s->q) & 65535;
		s->submitted += s->len[u];
	}
}

static inline bool hs_launch(struct hs_flow *s, u64 now)
{
	if (s->launched || hs_expire(s, now) ||
	    s->pending != (1U << HS_SLOTS) - 1 || !hs_identities_known(s))
		return false;
	s->launched = true;
	hs_account(s, 1);
	hs_account(s, 0);
	return true;
}

static inline u32 hs_length(const struct hs_flow *s)
{
	u32 n = ((s->phase + s->q) >> 16) * 8;

	return n < s->bytes - s->prefix ? n : s->bytes - s->prefix;
}

/* The last lease may extend past its final step without a successor. */
static inline u32 hs_slot(u32 prefix, u32 count)
{
	u32 slot = prefix / HS_STEP;

	return slot < count ? slot : count - 1;
}

static inline u64 hs_tag(const struct hs_flow *s)
{
	return (s->gen << 32) | (s->seq + 1U);
}

static inline bool hs_post(struct hs_flow *s, u32 u, u32 n, u64 now)
{
	if (hs_expire(s, now))
		return false;
	if (!s->started || u >= HS_SLOTS || !n || n > 200 ||
	    s->seq == 0xffffffffU || ((s->pending | s->gave) & (1U << u)) ||
	    s->sent[u] != s->receipts[u] || (!s->launched && s->opened != u) ||
	    (u ? n != 4 : s->prefix != s->submitted || n != hs_length(s))) {
		hs_stop(s, -EINVAL);
		return false;
	}
	s->tag[u] = hs_tag(s);
	s->issued[u] = ++s->seq;
	s->len[u] = n;
	s->pending |= 1U << u;
	s->completed &= ~(1U << u);
	s->opened |= 1U << u;
	if (s->launched)
		hs_account(s, u);
	return true;
}

/* Caller holds the same lock from hs_match through hs_expire and this
 * commit. Expiry can stop the stream but cannot change slot ownership.
 * Event Data success (1) reports bytes transferred. A terminal short
 * (13) ends playback. A stopped or unknown status proves no completion.
 */
static inline enum hs_action hs_receive_matched(struct hs_flow *s, u32 u,
					      u32 cc, u32 n, u32 sample, u64 now)
{
	if (cc != 1 && cc != 13) {
		hs_unresolved(s, -EPROTO);
		return HS_BAD;
	}
	s->receipts[u]++;
	s->pending &= ~(1U << u);
	s->completed |= 1U << u;
	s->last_receipt_ns = now;
	if (cc != 1 || n != s->len[u])
		hs_stop(s, -EREMOTEIO);
	else if (!u && s->prefix + n != s->submitted)
		hs_stop(s, -EIO);
	if (s->stopped)
		return HS_RETURN;
	if (u) {
		if (sample < s->nominal - s->nominal / 8 ||
		    sample > s->nominal + s->nominal / 8 || sample > (25U << 16)) {
			hs_stop(s, -ERANGE);
			return HS_RETURN;
		}
		/* No phase reset. Only the next OUT uses this confirmed Q16. */
		s->q = sample;
		s->valid_ns = now;
		s->accepted++;
	} else {
		s->prefix += n;
		s->progress_ns = now;
		if (s->prefix == s->bytes) {
			hs_stop(s, 0);
			return HS_RETURN;
		}
	}
	return HS_MORE;
}

/* Checked entry for callers with a value already in hand. */
static inline enum hs_action hs_receive(struct hs_flow *s, u32 u, u64 tag,
				      u32 cc, u32 n, u32 sample, u64 now)
{
	hs_expire(s, now);
	if (!hs_match(s, u, tag)) {
		hs_unresolved(s, -ESTALE);
		return HS_BAD;
	}
	return hs_receive_matched(s, u, cc, n, sample, now);
}

/* Untimed calls describe facts at the last observation. Use the _at
 * variants when a return or callback can arrive at a later time.
 */
static inline void hs_give(struct hs_flow *s, u32 u)
{
	u32 mask = u < HS_SLOTS ? 1U << u : 0;

	if (!(s->opened & mask) || (s->gave & mask)) {
		hs_unresolved(s, -EPROTO);
		return;
	}
	if (!(s->completed & mask) || !s->stopped)
		hs_unresolved(s, -ECANCELED);
	s->gave |= mask;
}

static inline void hs_callback(struct hs_flow *s, u32 u)
{
	u32 mask = u < HS_SLOTS ? 1U << u : 0;

	if (!(s->gave & mask) || (s->callbacks & mask)) {
		hs_unresolved(s, -EPROTO);
		return;
	}
	s->callbacks |= mask;
}

static inline void hs_give_at(struct hs_flow *s, u32 u, u64 now)
{
	hs_expire(s, now);
	hs_give(s, u);
}

static inline void hs_callback_at(struct hs_flow *s, u32 u, u64 now)
{
	hs_expire(s, now);
	hs_callback(s, u);
}
#endif
