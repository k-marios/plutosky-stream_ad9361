// SPDX-License-Identifier: GPL-2.0-only
/*
 * Host-side tests for the pure-logic parts of the receive path: the IPv4/UDP
 * classifier and the slot index rings.
 *
 * Build: cc -Wall -Wextra -I <linux>/drivers/net/ethernet/cadence \
 *        -o gemslot_lib_test gemslot_lib_test.c
 */

#include <stdio.h>
#include <string.h>

#include "macb_gemslot_lib.h"

#define GEMSLOT_TEST_RING	8
#define TEST_PORT		30002
#define OTHER_PORT		30003
#define TEST_HOST_PORT		40000
#define TEST_STREAM_ID		7
#define TEST_FRAME_CAP		2048

static int failures;

static void check(int ok, const char *what)
{
	if (!ok) {
		printf("FAIL %s\n", what);
		failures++;
	} else {
		printf("ok   %s\n", what);
	}
}

static void put_be16(__u8 *p, unsigned int v)
{
	p[0] = (__u8)(v >> 8);
	p[1] = (__u8)v;
}

static void put_be32(__u8 *p, __u32 v)
{
	p[0] = (__u8)(v >> 24);
	p[1] = (__u8)(v >> 16);
	p[2] = (__u8)(v >> 8);
	p[3] = (__u8)v;
}

static void put_be64(__u8 *p, __u64 v)
{
	put_be32(p, (__u32)(v >> 32));
	put_be32(p + 4, (__u32)v);
}

struct build_spec {
	unsigned int ethertype;
	unsigned int proto;
	unsigned int ihl;
	unsigned int frag;
	unsigned int dport;
	unsigned int sport;
	unsigned int payload;
	__u32 stream_id;
	__u32 class_codes;
	__u64 ticks;
	__u8 host_ip[4];
	int vlan;
	int trailer;
};

static struct build_spec default_spec(void)
{
	struct build_spec s = {
		.ethertype = GEMSLOT_ETHERTYPE_IPV4,
		.proto = GEMSLOT_IPPROTO_UDP,
		.ihl = GEMSLOT_IPV4_IHL,
		.dport = TEST_PORT,
		.sport = TEST_HOST_PORT,
		.payload = 0,
		.stream_id = TEST_STREAM_ID,
		.class_codes = 0x00010001u,
		.ticks = 0,
		.host_ip = { 192, 168, 2, 10 },
	};

	return s;
}

/*
 * Build one well-formed Ethernet frame in the given shape. The default shape
 * is what the fast path expects: untagged IPv4 without options, UDP, and a
 * VITA header with no payload. The payload must be word-aligned.
 */
static unsigned int build_frame(__u8 *f, const struct build_spec *s)
{
	unsigned int ip = GEMSLOT_ETH_HLEN;
	unsigned int ip_hl, udp, vita, len, trailer_len;
	unsigned int i;

	memset(f, 0, TEST_FRAME_CAP);
	trailer_len = s->trailer ? GEMSLOT_VITA_TRAILER_LEN : 0;
	if (s->payload % GEMSLOT_WORD_BYTES) {
		printf("FAIL test payload of %u bytes is not word-aligned\n",
		       s->payload);
		failures++;
		return 0;
	}
	f[5] = 0x02;
	f[11] = 0x03;
	put_be16(f + GEMSLOT_ETHERTYPE_OFF,
		 s->vlan ? GEMSLOT_ETHERTYPE_VLAN : s->ethertype);
	if (s->vlan) {
		put_be16(f + GEMSLOT_ETH_HLEN, 0x0064);
		put_be16(f + GEMSLOT_ETH_HLEN + 2, s->ethertype);
		ip += GEMSLOT_VLAN_TAG_LEN;
	}

	ip_hl = s->ihl * 4;
	udp = ip + ip_hl;
	vita = udp + GEMSLOT_UDP_HLEN;
	len = vita + GEMSLOT_VITA_HEADER_LEN + s->payload + trailer_len;
	if (len > TEST_FRAME_CAP) {
		printf("FAIL test frame of %u bytes is too large\n", len);
		failures++;
		return 0;
	}

	f[ip] = (__u8)(0x40 | s->ihl);
	put_be16(f + ip + 2, (__u16)(len - ip));
	put_be16(f + ip + 6, (__u16)s->frag);
	f[ip + 8] = 64;
	f[ip + 9] = (__u8)s->proto;
	/* Host to board: source 192.168.2.10 by default, destination
	 * 192.168.2.1. */
	for (i = 0; i < 4; i++)
		f[ip + 12 + i] = s->host_ip[i];
	f[ip + 16] = 192;
	f[ip + 17] = 168;
	f[ip + 18] = 2;
	f[ip + 19] = 1;

	put_be16(f + udp, (__u16)s->sport);
	put_be16(f + udp + 2, (__u16)s->dport);
	put_be16(f + udp + 4, (__u16)(len - ip - ip_hl));

	/* VITA header: data with stream id, class id and sample-count TSF. */
	put_be32(f + vita,
		 (GEMSLOT_VITA_PACKET_TYPE_DATA << 28) |
		 GEMSLOT_VITA_CLASS_PRESENT |
		 (s->trailer ? GEMSLOT_VITA_TRAILER_BIT : 0) |
		 GEMSLOT_VITA_TSF_SAMPLE_COUNT |
		 ((GEMSLOT_VITA_HEADER_LEN + s->payload + trailer_len) / 4));
	put_be32(f + vita + 4, s->stream_id);
	put_be32(f + vita + 8, 0);
	put_be32(f + vita + 12, s->class_codes);
	put_be64(f + vita + 16, s->ticks);
	if (s->trailer)
		put_be32(f + vita + GEMSLOT_VITA_HEADER_LEN + s->payload, 1);

	return len;
}

/* Rewrite the IPv4 and UDP lengths for a frame shortened to len bytes. */
static void set_frame_lengths(__u8 *f, unsigned int len)
{
	unsigned int ip = GEMSLOT_ETH_HLEN;
	unsigned int udp = ip + GEMSLOT_IPV4_HLEN;

	put_be16(f + ip + 2, (__u16)(len - GEMSLOT_ETH_HLEN));
	put_be16(f + udp + 4,
		 (__u16)(len - GEMSLOT_ETH_HLEN - GEMSLOT_IPV4_HLEN));
}

static void test_classifier(void)
{
	__u8 map[GEMSLOT_PORTMAP_BYTES];
	__u8 f[TEST_FRAME_CAP];
	struct build_spec s;
	unsigned int len;

	memset(map, 0, sizeof(map));
	gemslot_bit_assign(map, TEST_PORT, 1);

	check(gemslot_bit_test(map, TEST_PORT), "port set is present");
	check(!gemslot_bit_test(map, OTHER_PORT), "other port is absent");
	gemslot_bit_assign(map, TEST_PORT, 0);
	check(!gemslot_bit_test(map, TEST_PORT), "port clear removes it");
	gemslot_bit_assign(map, TEST_PORT, 1);

	s = default_spec();
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == TEST_PORT, "plain UDP port decodes");
	check(gemslot_steered(map, f, len), "matching port steers");

	s = default_spec();
	s.dport = OTHER_PORT;
	len = build_frame(f, &s);
	check(!gemslot_steered(map, f, len), "other port does not steer");

	s = default_spec();
	s.proto = 6;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == -1, "TCP is not classified");

	s = default_spec();
	s.ethertype = 0x0806;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == -1, "ARP is not classified");

	s = default_spec();
	s.frag = 0x0020;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == -1, "later fragment is not classified");

	s = default_spec();
	s.frag = 0x2000;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == -1,
	      "first fragment carrying more fragments is not classified");

	s = default_spec();
	s.frag = 0x4000;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == TEST_PORT,
	      "don't-fragment frame still decodes");

	/* VLAN tags and IPv4 options shift the fixed 14 + 20 + 8 byte header
	 * the depacketizer reads, so they stay on the normal stack. */
	s = default_spec();
	s.vlan = 1;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == -1, "VLAN tagged frame is rejected");
	check(!gemslot_steered(map, f, len), "VLAN tagged frame does not steer");

	s = default_spec();
	s.ihl = 6;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == -1, "IPv4 options are rejected");

	s = default_spec();
	len = build_frame(f, &s);
	f[GEMSLOT_ETH_HLEN] = 0x46;
	check(gemslot_udp_dport(f, len) == -1,
	      "IHL above five is rejected in a plain frame");
	f[GEMSLOT_ETH_HLEN] = 0x43;
	check(gemslot_udp_dport(f, len) == -1, "short IHL is rejected");
	f[GEMSLOT_ETH_HLEN] = 0x60 | GEMSLOT_IPV4_IHL;
	check(gemslot_udp_dport(f, len) == -1, "IPv6 version is rejected");

	/* A frame that cannot hold the fixed header never reaches the UDP
	 * decode. */
	s = default_spec();
	s.payload = 4;
	len = build_frame(f, &s);
	check(gemslot_udp_dport(f, len) == TEST_PORT, "frame with payload decodes");
	check(gemslot_udp_dport(f, len - 1) == -1,
	      "frame truncated by one byte is rejected");
	check(gemslot_udp_dport(f, 4) == -1, "runt frame is rejected");
	check(gemslot_udp_dport(f, GEMSLOT_FRAME_HEADER_LEN - 1) == -1,
	      "frame short of the fixed header is rejected");

	/* Ethernet padding past the IPv4 total length is not part of the
	 * packet and the fixed-offset fast path would read it as payload. */
	len = build_frame(f, &s);
	put_be16(f + len, 0);
	put_be16(f + len + 2, 0);
	len += 4;
	check(gemslot_udp_dport(f, len) == -1,
	      "padding past the IPv4 total length is rejected");

	/* The IPv4 and UDP length fields have to agree with the frame and with
	 * each other. */
	len = build_frame(f, &s);
	put_be16(f + GEMSLOT_ETH_HLEN + 2,
		 (__u16)(len - GEMSLOT_ETH_HLEN + 4));
	check(gemslot_udp_dport(f, len) == -1,
	      "oversized IPv4 total length is rejected");
	put_be16(f + GEMSLOT_ETH_HLEN + 2,
		 (__u16)(len - GEMSLOT_ETH_HLEN - 4));
	check(gemslot_udp_dport(f, len) == -1,
	      "undersized IPv4 total length is rejected");

	len = build_frame(f, &s);
	put_be16(f + GEMSLOT_ETH_HLEN + GEMSLOT_IPV4_HLEN + 4, 8);
	check(gemslot_udp_dport(f, len) == -1,
	      "UDP length shorter than the IPv4 payload is rejected");
	put_be16(f + GEMSLOT_ETH_HLEN + GEMSLOT_IPV4_HLEN + 4,
		 (__u16)(len - GEMSLOT_ETH_HLEN - GEMSLOT_IPV4_HLEN + 4));
	check(gemslot_udp_dport(f, len) == -1,
	      "UDP length longer than the IPv4 payload is rejected");
}

static void test_source_filter(void)
{
	__u8 map[GEMSLOT_PORTMAP_BYTES];
	__u8 f[TEST_FRAME_CAP];
	struct gemslot_steer_filter filter;
	struct gemslot_udp_flow flow;
	struct build_spec s;
	unsigned int len;

	memset(map, 0, sizeof(map));
	gemslot_bit_assign(map, TEST_PORT, 1);

	s = default_spec();
	len = build_frame(f, &s);
	check(gemslot_udp_flow(f, len, &flow) &&
	      flow.saddr == 0xc0a8020au &&
	      flow.sport == TEST_HOST_PORT && flow.dport == TEST_PORT,
	      "flow decoder reports the host tuple");

	filter.host_ip = 0xc0a8020au; /* 192.168.2.10 in host byte order */
	filter.host_port = TEST_HOST_PORT;
	filter.udp_port = TEST_PORT;
	check(gemslot_steered_tx(map, &filter, f, len),
	      "matching source address and port steers");
	check(gemslot_steered(map, f, len),
	      "legacy port-only steering still matches");

	filter.host_ip = 0xc0a8020bu;
	check(!gemslot_steered_tx(map, &filter, f, len),
	      "another source address does not steer");
	filter.host_ip = 0xc0a8020au;

	filter.host_port = TEST_HOST_PORT + 1;
	check(!gemslot_steered_tx(map, &filter, f, len),
	      "another source port does not steer");
	filter.host_port = TEST_HOST_PORT;

	filter.udp_port = OTHER_PORT;
	check(!gemslot_steered_tx(map, &filter, f, len),
	      "another stream port does not steer");
	filter.udp_port = TEST_PORT;

	s = default_spec();
	s.host_ip[3] = 11; /* 192.168.2.11 */
	len = build_frame(f, &s);
	check(!gemslot_steered_tx(map, &filter, f, len),
	      "frame from another host does not steer");
	check(gemslot_steered(map, f, len),
	      "legacy path ignores the source address");

	s = default_spec();
	s.sport = TEST_HOST_PORT + 1;
	len = build_frame(f, &s);
	check(!gemslot_steered_tx(map, &filter, f, len),
	      "frame from another source port does not steer");

	s = default_spec();
	s.vlan = 1;
	len = build_frame(f, &s);
	check(!gemslot_steered_tx(map, &filter, f, len),
	      "VLAN tagged frame does not steer with a source filter");
}

static void test_tx_frame_check(void)
{
	__u8 f[TEST_FRAME_CAP];
	struct build_spec s;
	__u32 samples = 0;
	__u64 ticks = 0;
	unsigned int len, i;
	char what[80];

	/* Valid frames in each format at the standard MTU. */
	s = default_spec();
	s.payload = 1444;
	s.ticks = 1000;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK, "valid cs12 frame is accepted");
	check(samples == 481 && ticks == 1000,
	      "cs12 sample count and timestamp come back");

	s = default_spec();
	s.payload = 1444;
	s.class_codes = 0x00010002u;
	s.ticks = 0x0000000100000007ull;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS8, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK, "valid cs8 frame is accepted");
	check(samples == 722 && ticks == 0x0000000100000007ull,
	      "cs8 sample count and 64-bit timestamp come back");

	s = default_spec();
	s.payload = 1420;
	s.class_codes = 0x00010003u;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_BFP8, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK, "valid bfp8 frame is accepted");
	check(samples == 688, "bfp8 sample count is whole blocks");

	/* End of burst: the trailer comes off the payload. */
	s = default_spec();
	s.payload = 1444;
	s.trailer = 1;
	s.ticks = 5000;
	len = build_frame(f, &s);
	check(len == GEMSLOT_VITA_OFFSET + GEMSLOT_VITA_HEADER_LEN +
		     1444 + GEMSLOT_VITA_TRAILER_LEN,
	      "trailer frame length includes header, payload and trailer");
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK, "end-of-burst frame with trailer is accepted");
	check(samples == 481, "trailer is trimmed from the payload");

	/* Shortest mid-burst frame: one padded payload word, no trailer. */
	s = default_spec();
	s.payload = 4;
	len = build_frame(f, &s);
	check(len == GEMSLOT_MIN_FRAME_LEN,
	      "one-sample frame has the minimum frame length");
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK && samples == 1,
	      "one-sample cs12 frame is accepted");

	/* Anything shorter than a header plus one word is dropped. The 67-69
	 * byte frames with the trailer bit set have a body shorter than
	 * the trailer that the depacketizer subtracts. */
	s = default_spec();
	s.payload = 4;
	s.trailer = 1;
	build_frame(f, &s);
	snprintf(what, sizeof(what), "frame of 65 bytes is rejected");
	check(gemslot_tx_frame_check(f, 65, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_SHORT, what);
	snprintf(what, sizeof(what), "frame of 66 bytes is rejected");
	check(gemslot_tx_frame_check(f, 66, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_SHORT, what);
	for (i = 67; i <= 69; i++) {
		snprintf(what, sizeof(what),
			 "trailer frame of %u bytes is rejected", i);
		check(gemslot_tx_frame_check(f, i, TEST_STREAM_ID,
					     GEMSLOT_FORMAT_CS12,
					     &samples, &ticks) ==
		      GEMSLOT_FRAME_SHORT, what);
	}

	/* A trailer-only end-of-burst frame carries no samples. It is 70
	 * bytes: the header and the trailer with an empty payload. The kernel
	 * pump accepts it with a sample count of zero and its timestamp as the
	 * end tick, for every format.
	 */
	s = default_spec();
	s.payload = 0;
	s.trailer = 1;
	s.ticks = 0x0000000200000003ull;
	len = build_frame(f, &s);
	check(len == GEMSLOT_MIN_FRAME_LEN,
	      "trailer-only end-of-burst frame is 70 bytes");
	samples = 1234;
	ticks = 0;
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK && samples == 0 &&
	      ticks == 0x0000000200000003ull,
	      "trailer-only cs12 frame has no samples and the packet stamp");

	s.class_codes = 0x00010002u;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS8, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK && samples == 0,
	      "trailer-only cs8 frame is accepted with no samples");
	s.class_codes = 0x00010003u;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_BFP8, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK && samples == 0,
	      "trailer-only bfp8 frame is accepted with no samples");

	/* The shortest end-of-burst frame with a sample: a cs12 payload word
	 * holds one sample and one padding byte, then the trailer. A
	 * non-empty payload with a whole sample is not padding-only, so it
	 * remains accepted.
	 */
	s = default_spec();
	s.payload = 4;
	s.trailer = 1;
	s.ticks = 6000;
	len = build_frame(f, &s);
	check(len == GEMSLOT_FRAME_HEADER_LEN + 2 * GEMSLOT_WORD_BYTES,
	      "one-sample end-of-burst frame is 74 bytes");
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_OK && samples == 1 && ticks == 6000,
	      "cs12 end-of-burst frame with one sample is accepted");

	/* Without the trailer bit an empty payload has nothing to play. */
	s = default_spec();
	s.payload = 0;
	len = build_frame(f, &s);
	check(len == GEMSLOT_FRAME_HEADER_LEN,
	      "empty non-end-of-burst frame is 66 bytes");
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_SHORT,
	      "empty non-end-of-burst frame is rejected");

	/* A bfp8 frame shorter than one block has no whole block to play. A
	 * non-empty payload without a whole sample or block is dropped even
	 * with the trailer bit set: only the empty trailer-only end-of-burst
	 * frame has zero samples.
	 */
	s = default_spec();
	s.payload = 4;
	s.class_codes = 0x00010003u;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_BFP8, &samples, &ticks) ==
	      GEMSLOT_FRAME_PAYLOAD,
	      "bfp8 frame shorter than one block is rejected");
	for (i = 1; i <= 3; i++) {
		s = default_spec();
		s.payload = GEMSLOT_WORD_BYTES * i;
		s.class_codes = 0x00010003u;
		s.trailer = 1;
		len = build_frame(f, &s);
		snprintf(what, sizeof(what),
			 "padding-only bfp8 trailer frame of %u bytes is rejected",
			 s.payload);
		check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
					     GEMSLOT_FORMAT_BFP8,
					     &samples, &ticks) ==
		      GEMSLOT_FRAME_PAYLOAD, what);
	}
	s = default_spec();
	s.payload = 32;
	s.class_codes = 0x00010003u;
	s.trailer = 1;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_BFP8, &samples, &ticks) ==
	      GEMSLOT_FRAME_PAYLOAD,
	      "bfp8 trailer frame short of one block is rejected");

	/* A VITA size is a whole number of 32-bit words, so a trailer frame
	 * cannot carry only 1-3 payload bytes. A cs12 payload of 1 or 2 bytes
	 * (zero samples) or a bfp8 payload of 1-3 bytes would leave the frame
	 * off the word grid, and it is dropped as a length error before the
	 * payload geometry is measured.
	 */
	s = default_spec();
	s.payload = 4;
	s.trailer = 1;
	len = build_frame(f, &s);
	for (i = 1; i <= 3; i++) {
		set_frame_lengths(f, len - i);
		snprintf(what, sizeof(what),
			 "trailer frame with a %u-byte payload tail is rejected",
			 4 - i);
		check(gemslot_tx_frame_check(f, len - i, TEST_STREAM_ID,
					     GEMSLOT_FORMAT_CS12,
					     &samples, &ticks) ==
		      GEMSLOT_FRAME_LENGTH, what);
	}

	s.class_codes = 0x00010003u;
	len = build_frame(f, &s);
	for (i = 1; i <= 3; i++) {
		set_frame_lengths(f, len - i);
		snprintf(what, sizeof(what),
			 "bfp8 trailer frame with a %u-byte payload tail is rejected",
			 4 - i);
		check(gemslot_tx_frame_check(f, len - i, TEST_STREAM_ID,
					     GEMSLOT_FORMAT_BFP8,
					     &samples, &ticks) ==
		      GEMSLOT_FRAME_LENGTH, what);
	}

	/* Wrong stream id and class id. */
	s = default_spec();
	s.payload = 1444;
	s.stream_id = TEST_STREAM_ID + 1;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_STREAM_ID, "another stream's frame is rejected");

	s = default_spec();
	s.payload = 1444;
	s.class_codes = 0x00010002u;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_CLASS,
	      "packet class for another format is rejected");
	s.class_codes = 0x00020001u;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_CLASS, "wrong information class is rejected");

	/* Header fields the depacketizer relies on. */
	s = default_spec();
	s.payload = 1444;
	len = build_frame(f, &s);
	put_be32(f + GEMSLOT_VITA_OFFSET,
		 gemslot_be32(f + GEMSLOT_VITA_OFFSET) & ~(0xfu << 28));
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_HEADER, "non-data packet type is rejected");

	len = build_frame(f, &s);
	put_be32(f + GEMSLOT_VITA_OFFSET,
		 gemslot_be32(f + GEMSLOT_VITA_OFFSET) &
		 ~GEMSLOT_VITA_CLASS_PRESENT);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_HEADER, "missing class id is rejected");

	len = build_frame(f, &s);
	put_be32(f + GEMSLOT_VITA_OFFSET,
		 (gemslot_be32(f + GEMSLOT_VITA_OFFSET) &
		  ~GEMSLOT_VITA_TSF_MASK) | (2u << 20));
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_HEADER,
	      "non-sample-count timestamp is rejected");

	/* VITA size field disagreeing with the frame. */
	len = build_frame(f, &s);
	put_be32(f + GEMSLOT_VITA_OFFSET,
		 (gemslot_be32(f + GEMSLOT_VITA_OFFSET) & ~0xffffu) |
		 ((gemslot_be32(f + GEMSLOT_VITA_OFFSET) & 0xffffu) + 1));
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_LENGTH,
	      "VITA size disagreeing with the frame is rejected");

	s = default_spec();
	s.payload = 4;
	s.trailer = 1;
	len = build_frame(f, &s);
	put_be32(f + GEMSLOT_VITA_OFFSET,
		 (gemslot_be32(f + GEMSLOT_VITA_OFFSET) & ~0xffffu) | 6);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_LENGTH,
	      "VITA size too short for header and trailer is rejected");

	/* Payload geometry for block floating point. */
	s = default_spec();
	s.payload = 32;
	s.class_codes = 0x00010003u;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_BFP8, &samples, &ticks) ==
	      GEMSLOT_FRAME_PAYLOAD,
	      "bfp8 payload too short for one block is rejected");
	s.payload = 40;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_BFP8, &samples, &ticks) ==
	      GEMSLOT_FRAME_PAYLOAD,
	      "bfp8 payload with excess padding is rejected");

	/* A malformed IPv4/UDP header is rejected as a header error. */
	s = default_spec();
	s.payload = 1444;
	len = build_frame(f, &s);
	put_be16(f + GEMSLOT_ETH_HLEN + 2,
		 (__u16)(len - GEMSLOT_ETH_HLEN + 4));
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_HEADER,
	      "frame with disagreeing IPv4 length is rejected");

	/* A timestamp whose end tick would wrap cannot be accounted for. */
	s = default_spec();
	s.payload = 1444;
	s.ticks = GEMSLOT_TICKS_MAX;
	len = build_frame(f, &s);
	check(gemslot_tx_frame_check(f, len, TEST_STREAM_ID,
				     GEMSLOT_FORMAT_CS12, &samples, &ticks) ==
	      GEMSLOT_FRAME_TIMESTAMP,
	      "timestamp that overflows end ticks is rejected");
}

static void test_ring(void)
{
	struct gemslot_ring r;
	__u16 slots[GEMSLOT_TEST_RING];
	unsigned int i;
	int idx;
	int ok;

	gemslot_ring_init(&r, GEMSLOT_TEST_RING);
	check(gemslot_ring_count(&r) == 0, "new ring is empty");
	check(gemslot_ring_pop(&r) == -1, "pop of an empty ring fails");

	ok = 1;
	for (i = 0; i < GEMSLOT_TEST_RING - 1; i++) {
		idx = gemslot_ring_push(&r);
		if (idx < 0) {
			ok = 0;
			break;
		}
		slots[idx] = (__u16)i;
	}
	check(ok, "ring holds capacity minus one entries");
	check(gemslot_ring_count(&r) == GEMSLOT_TEST_RING - 1,
	      "count matches what went in");
	check(gemslot_ring_space(&r) == 0, "full ring reports no space");
	check(gemslot_ring_push(&r) == -1, "push past capacity fails");

	ok = 1;
	for (i = 0; i < GEMSLOT_TEST_RING - 1; i++) {
		idx = gemslot_ring_pop(&r);
		if (idx < 0 || slots[idx] != (__u16)i) {
			ok = 0;
			break;
		}
	}
	check(ok, "entries come back in order");
	check(gemslot_ring_count(&r) == 0, "drained ring is empty");

	/* Wrap the indices many times over to catch a mask mistake. */
	ok = 1;
	for (i = 0; i < 1000; i++) {
		idx = gemslot_ring_push(&r);
		if (idx < 0) {
			ok = 0;
			break;
		}
		slots[idx] = (__u16)i;
		idx = gemslot_ring_pop(&r);
		if (idx < 0 || slots[idx] != (__u16)i) {
			ok = 0;
			break;
		}
	}
	check(ok, "push and pop survive wrapping");
}

static void test_slot_return(void)
{
	struct gemslot_ring free_ring;
	__u16 free_buf[GEMSLOT_TEST_RING];
	__u8 outstanding[2];
	unsigned int i;
	int rc;

	gemslot_ring_init(&free_ring, GEMSLOT_TEST_RING);
	memset(outstanding, 0, sizeof(outstanding));
	memset(free_buf, 0xff, sizeof(free_buf));

	rc = gemslot_slot_return(&free_ring, free_buf, outstanding, 7);
	check(rc == -EINVAL, "returning a slot that is not held fails");
	check(gemslot_ring_count(&free_ring) == 0,
	      "a refused return leaves the free ring empty");

	gemslot_bit_assign(outstanding, 7, 1);
	rc = gemslot_slot_return(&free_ring, free_buf, outstanding, 7);
	check(rc == 0, "returning a held slot succeeds");
	check(!gemslot_bit_test(outstanding, 7),
	      "a returned slot is no longer outstanding");
	check(gemslot_ring_count(&free_ring) == 1,
	      "a returned slot lands on the free ring");
	rc = gemslot_slot_return(&free_ring, free_buf, outstanding, 7);
	check(rc == -EINVAL, "returning the same slot twice is refused");
	check(gemslot_ring_count(&free_ring) == 1,
	      "a refused duplicate does not add an entry");

	/* Fill the free ring, then try to return another held slot. The slot
	 * must stay outstanding instead of being lost to the -ENOSPC. */
	gemslot_ring_init(&free_ring, GEMSLOT_TEST_RING);
	for (i = 0; i < GEMSLOT_TEST_RING - 1; i++) {
		int idx = gemslot_ring_push(&free_ring);

		if (idx < 0)
			break;
		free_buf[idx] = (__u16)i;
	}
	check(gemslot_ring_space(&free_ring) == 0, "free ring is full");
	memset(outstanding, 0, sizeof(outstanding));
	gemslot_bit_assign(outstanding, 7, 1);
	rc = gemslot_slot_return(&free_ring, free_buf, outstanding, 7);
	check(rc == -ENOSPC, "returning to a full free ring reports no space");
	check(gemslot_bit_test(outstanding, 7),
	      "a slot refused by a full ring stays outstanding");
	check(gemslot_ring_count(&free_ring) == GEMSLOT_TEST_RING - 1,
	      "a refused return leaves the free ring full");

	/* Freeing one entry lets the outstanding slot through. */
	check(gemslot_ring_pop(&free_ring) >= 0,
	      "pop makes room in the free ring");
	rc = gemslot_slot_return(&free_ring, free_buf, outstanding, 7);
	check(rc == 0, "a retried return succeeds once there is room");
	check(!gemslot_bit_test(outstanding, 7),
	      "the retried slot is no longer outstanding");
	check(gemslot_ring_count(&free_ring) == GEMSLOT_TEST_RING - 1,
	      "the free ring is full again after the retry");
}

static void test_return_steered(void)
{
	struct gemslot_ring steer, free_ring;
	__u16 steer_buf[GEMSLOT_TEST_RING][2];
	__u16 free_buf[GEMSLOT_TEST_RING];
	__u8 outstanding[2];
	unsigned int returned;
	int idx;

	gemslot_ring_init(&steer, GEMSLOT_TEST_RING);
	gemslot_ring_init(&free_ring, GEMSLOT_TEST_RING);
	memset(outstanding, 0, sizeof(outstanding));

	/* Slot 5 is with the consumer, slots 3 and 4 were never read. */
	idx = gemslot_ring_push(&steer);
	steer_buf[idx][0] = 3;
	steer_buf[idx][1] = 1514;
	idx = gemslot_ring_push(&steer);
	steer_buf[idx][0] = 4;
	steer_buf[idx][1] = 60;
	gemslot_bit_assign(outstanding, 3, 1);
	gemslot_bit_assign(outstanding, 4, 1);
	gemslot_bit_assign(outstanding, 5, 1);

	returned = gemslot_return_steered(&steer, steer_buf, 0,
					  sizeof(steer_buf[0]), &free_ring,
					  free_buf, outstanding);
	check(returned == 2 && gemslot_ring_count(&steer) == 0,
	      "every steered slot is returned");
	check(gemslot_ring_count(&free_ring) == 2 && free_buf[0] == 3 &&
	      free_buf[1] == 4,
	      "the steered slots land on the free ring");
	check(!gemslot_bit_test(outstanding, 3) &&
	      !gemslot_bit_test(outstanding, 4) &&
	      gemslot_bit_test(outstanding, 5),
	      "a slot the consumer holds stays with it");
}

static void test_reclaim_slots(void)
{
	struct gemslot_ring steer, free_ring;
	__u16 steer_buf[GEMSLOT_TEST_RING];
	__u16 free_buf[GEMSLOT_TEST_RING];
	__u8 outstanding[2];
	unsigned int i, returned, left;
	int idx, ok;

	gemslot_ring_init(&steer, GEMSLOT_TEST_RING);
	gemslot_ring_init(&free_ring, GEMSLOT_TEST_RING);
	memset(outstanding, 0, sizeof(outstanding));

	/* Three frames are on the steer ring and one more slot was polled by
	 * the closed consumer. */
	for (i = 0; i < 3; i++) {
		idx = gemslot_ring_push(&steer);
		steer_buf[idx] = (__u16)i;
		gemslot_bit_assign(outstanding, i, 1);
	}
	gemslot_bit_assign(outstanding, 5, 1);

	returned = gemslot_reclaim_slots(&steer, steer_buf, 0,
					 sizeof(steer_buf[0]), &free_ring,
					 free_buf, outstanding, 8, &left);
	check(returned == 4 && left == 0,
	      "reclaim returns steered and outstanding slots");
	check(gemslot_ring_count(&steer) == 0, "reclaim drains the steer ring");
	check(gemslot_ring_count(&free_ring) == 4,
	      "reclaimed slots land on the free ring");
	check(!gemslot_bit_test(outstanding, 0) &&
	      !gemslot_bit_test(outstanding, 1) &&
	      !gemslot_bit_test(outstanding, 2) &&
	      !gemslot_bit_test(outstanding, 5),
	      "reclaim clears every outstanding bit it returns");

	ok = 1;
	for (i = 0; i < 4; i++) {
		idx = gemslot_ring_pop(&free_ring);
		if (idx < 0 || free_buf[idx] != (i < 3 ? (__u16)i : 5))
			ok = 0;
	}
	check(ok, "reclaimed slots come back in order");

	/* With the free ring full the slot must stay outstanding and the steer
	 * entry must stay queued, so a later attempt can still return them. */
	gemslot_ring_init(&steer, GEMSLOT_TEST_RING);
	gemslot_ring_init(&free_ring, GEMSLOT_TEST_RING);
	memset(outstanding, 0, sizeof(outstanding));
	for (i = 0; i < GEMSLOT_TEST_RING - 1; i++) {
		idx = gemslot_ring_push(&free_ring);
		free_buf[idx] = (__u16)i;
	}
	idx = gemslot_ring_push(&steer);
	steer_buf[idx] = 7;
	gemslot_bit_assign(outstanding, 7, 1);
	returned = gemslot_reclaim_slots(&steer, steer_buf, 0,
					 sizeof(steer_buf[0]), &free_ring,
					 free_buf, outstanding, 8, &left);
	check(returned == 0 && left == 1,
	      "a full free ring leaves the slot outstanding");
	check(gemslot_ring_count(&steer) == 1 &&
	      gemslot_bit_test(outstanding, 7),
	      "the steer entry and outstanding bit are kept");
	check(gemslot_ring_pop(&free_ring) >= 0,
	      "pop makes room in the free ring");
	returned = gemslot_reclaim_slots(&steer, steer_buf, 0,
					 sizeof(steer_buf[0]), &free_ring,
					 free_buf, outstanding, 8, &left);
	check(returned == 1 && left == 0,
	      "reclaim succeeds once there is room");
	check(gemslot_ring_count(&steer) == 0 &&
	      !gemslot_bit_test(outstanding, 7),
	      "the retried slot is removed and its bit cleared");
}

int main(void)
{
	test_classifier();
	test_source_filter();
	test_tx_frame_check();
	test_ring();
	test_slot_return();
	test_return_steered();
	test_reclaim_slots();

	if (failures) {
		printf("%d failure(s)\n", failures);
		return 1;
	}

	printf("all tests passed\n");

	return 0;
}
