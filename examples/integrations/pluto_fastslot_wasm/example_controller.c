/*
 * Example pure-compute C99 closed-loop controller for org.remoterf.pluto_fastslot.
 *
 * Behavior:
 *   - On rrfs_init(): stores channel/power/payload bounds and schedules LISTEN
 *     on channel 0 for slot 0.
 *   - On rrfs_on_obs():
 *       * If a valid PHY frame was decoded (rx_ok == 1), schedules a TX ACK reply
 *         for slot + 1 on the same channel, adapting MCS to the measured SNR
 *         (>= 18 dB -> 16-QAM, >= 10 dB -> QPSK, else BPSK) and echoing the first
 *         up to 8 payload bytes.
 *       * Otherwise hops round-robin across configured channels and schedules
 *         LISTEN for slot + 1.
 *
 * Compile to a zero-import WebAssembly binary (wasm-ld exports linear memory
 * as "memory" by default):
 *
 *   clang --target=wasm32 -O3 -nostdlib -Wl,--no-entry \
 *     -Wl,--export=rrfs_buf_ptr \
 *     -Wl,--export=rrfs_init \
 *     -Wl,--export=rrfs_on_obs \
 *     -o controller.wasm example_controller.c
 */
#include "rrfs_wasm.h"

static uint8_t  g_buf[RRFS_WASM_BUF_BYTES];
static uint8_t  g_channels = 1u;
static uint8_t  g_max_payload = 0u;
static uint8_t  g_next_ch = 0u;
static uint16_t g_tx_seq = 0u;

static void write_decision_hdr(
    uint32_t for_slot,
    uint8_t  act,
    uint8_t  ch,
    uint8_t  mcs,
    uint8_t  pwr_idx,
    uint8_t  link_id,
    uint8_t  kind,
    uint16_t seq,
    uint8_t  plen
) {
    rrfs_decision_t *dec = (rrfs_decision_t *)g_buf;
    dec->for_slot = for_slot;
    dec->act      = act;
    dec->ch       = ch;
    dec->mcs      = mcs;
    dec->pwr_idx  = pwr_idx;
    dec->link_id  = link_id;
    dec->kind     = kind;
    dec->seq      = seq;
    dec->plen     = plen;
}

int32_t rrfs_buf_ptr(void) {
    return (int32_t)(uintptr_t)g_buf;
}

int32_t rrfs_init(int32_t hello_len) {
    if (hello_len < (int32_t)sizeof(rrfs_hello_t)) {
        return -1;
    }
    const rrfs_hello_t *hello = (const rrfs_hello_t *)g_buf;
    g_channels    = (hello->channels > 0u) ? hello->channels : 1u;
    g_max_payload = hello->max_payload;
    g_next_ch     = 0u;
    g_tx_seq      = 0u;

    /* Schedule slot 0 as LISTEN on channel 0. */
    write_decision_hdr(0u, RRFS_ACT_LISTEN, 0u, 0u, 0u, 0u, 0u, 0u, 0u);
    return (int32_t)sizeof(rrfs_decision_t);
}

int32_t rrfs_on_obs(int32_t obs_len) {
    if (obs_len < (int32_t)sizeof(rrfs_obs_base_t)) {
        return -1;
    }

    /* Copy needed observation fields before overwriting g_buf with the Decision. */
    const rrfs_obs_base_t *obs = (const rrfs_obs_base_t *)g_buf;
    const uint32_t next_slot = obs->slot + 1u;
    const uint8_t  rx_ch     = obs->ch;
    const float    snr_db    = obs->snr_db;
    const uint8_t  rx_ok     = obs->rx_ok;

    if (rx_ok == 1u && obs_len >= (int32_t)(sizeof(rrfs_obs_base_t) + sizeof(rrfs_obs_rx_t))) {
        const rrfs_obs_rx_t *rx = (const rrfs_obs_rx_t *)(g_buf + sizeof(rrfs_obs_base_t));
        const uint8_t  link_id  = rx->link_id;
        const uint16_t rx_seq   = rx->seq;
        const uint8_t  rx_plen  = rx->plen;
        const int32_t  avail    = obs_len - (int32_t)(sizeof(rrfs_obs_base_t) + sizeof(rrfs_obs_rx_t));

        uint8_t reply_len = rx_plen;
        if (avail < 0) {
            reply_len = 0u;
        } else if ((int32_t)reply_len > avail) {
            reply_len = (uint8_t)avail;
        }
        if (reply_len > 8u) {
            reply_len = 8u;
        }
        if (reply_len > g_max_payload) {
            reply_len = g_max_payload;
        }

        uint8_t reply_buf[8];
        const uint8_t *rx_payload = g_buf + sizeof(rrfs_obs_base_t) + sizeof(rrfs_obs_rx_t);
        for (uint8_t i = 0u; i < reply_len; i++) {
            reply_buf[i] = rx_payload[i];
        }

        uint8_t mcs = RRFS_MCS_BPSK;
        if (snr_db >= 18.0f) {
            mcs = RRFS_MCS_16QAM;
        } else if (snr_db >= 10.0f) {
            mcs = RRFS_MCS_QPSK;
        }

        const uint8_t tx_ch = (rx_ch < g_channels) ? rx_ch : 0u;
        g_tx_seq++;
        write_decision_hdr(next_slot, RRFS_ACT_TX, tx_ch, mcs, 0u, link_id, 1u, rx_seq, reply_len);
        uint8_t *out_payload = g_buf + sizeof(rrfs_decision_t);
        for (uint8_t i = 0u; i < reply_len; i++) {
            out_payload[i] = reply_buf[i];
        }
        return (int32_t)(sizeof(rrfs_decision_t) + reply_len);
    }

    /* No frame decoded: hop to the next channel and listen. */
    g_next_ch = (uint8_t)((g_next_ch + 1u) % g_channels);
    write_decision_hdr(next_slot, RRFS_ACT_LISTEN, g_next_ch, 0u, 0u, 0u, 0u, 0u, 0u);
    return (int32_t)sizeof(rrfs_decision_t);
}
