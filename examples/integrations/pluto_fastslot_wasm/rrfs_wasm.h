/*
 * RRFS-WASM v1 binary ABI for org.remoterf.pluto_fastslot closed_loop controllers.
 *
 * Pure-compute WebAssembly modules run inside the cgroup-supervised Pluto worker
 * with zero host imports, deterministic per-call fuel caps, and a hard linear
 * memory cap (1..16 MiB).
 *
 * Build with clang (LLVM wasm32 target, zero libc/WASI imports;
 * wasm-ld exports linear memory as "memory" by default):
 *
 *   clang --target=wasm32 -O3 -nostdlib -Wl,--no-entry \
 *     -Wl,--export=rrfs_buf_ptr \
 *     -Wl,--export=rrfs_init \
 *     -Wl,--export=rrfs_on_obs \
 *     -o controller.wasm example_controller.c
 */
#ifndef RRFS_WASM_H
#define RRFS_WASM_H

#include <stdint.h>

#define RRFS_WASM_BUF_BYTES 512u
#define RRFS_MAX_PAYLOAD    255u

/* Slot action codes (matching remoterf_device_core.adapters.pluto_fastslot.control) */
#define RRFS_ACT_IDLE   0u
#define RRFS_ACT_LISTEN 1u
#define RRFS_ACT_TX     2u

/* Observation reason codes */
#define RRFS_REASON_OK               0u
#define RRFS_REASON_MISSED_DECISION  1u
#define RRFS_REASON_DUTY_BLOCKED     2u
#define RRFS_REASON_INVALID_DECISION 3u
#define RRFS_REASON_HEARTBEAT_STALE  4u
#define RRFS_REASON_LATE_SKIP        5u

/* Built-in burst PHY modulation & coding schemes */
#define RRFS_MCS_BPSK  0u
#define RRFS_MCS_QPSK  1u
#define RRFS_MCS_16QAM 2u

#if defined(__GNUC__) || defined(__clang__)
#define RRFS_PACKED __attribute__((packed))
#else
#define RRFS_PACKED
#endif

/*
 * Hello body (<IBBBQ, 15 bytes) written to rrfs_buf_ptr() before rrfs_init(15).
 */
typedef struct RRFS_PACKED {
    uint32_t slot_period_us;
    uint8_t  channels;
    uint8_t  power_levels;
    uint8_t  max_payload;
    uint64_t first_slot_unix_us;
} rrfs_hello_t;

/*
 * Obs base body (<IQBBBffB, 24 bytes) written to rrfs_buf_ptr() before rrfs_on_obs(len).
 * When rx_ok == 1, immediately followed by rrfs_obs_rx_t (6 bytes) and payload[plen].
 */
typedef struct RRFS_PACKED {
    uint32_t slot;
    uint64_t slot_start_unix_us;
    uint8_t  action;
    uint8_t  reason;
    uint8_t  ch;
    float    energy_dbfs;
    float    snr_db;
    uint8_t  rx_ok;
} rrfs_obs_base_t;

typedef struct RRFS_PACKED {
    uint8_t  link_id;
    uint8_t  kind;
    uint16_t seq;
    uint8_t  mcs;
    uint8_t  plen;
} rrfs_obs_rx_t;

/*
 * Decision body (<IBBBBBBHB, 13 bytes) written into rrfs_buf_ptr() by rrfs_init or
 * rrfs_on_obs, immediately followed by payload[plen]. Return 13 + plen (<= 512) to
 * submit the decision, 0 for no decision, or < 0 to stop the run cleanly.
 */
typedef struct RRFS_PACKED {
    uint32_t for_slot;
    uint8_t  act;
    uint8_t  ch;
    uint8_t  mcs;
    uint8_t  pwr_idx;
    uint8_t  link_id;
    uint8_t  kind;
    uint16_t seq;
    uint8_t  plen;
} rrfs_decision_t;

/* Compile-time ABI layout checks (C99-compatible). */
typedef char _rrfs_check_hello_size[sizeof(rrfs_hello_t) == 15u ? 1 : -1];
typedef char _rrfs_check_obs_base_size[sizeof(rrfs_obs_base_t) == 24u ? 1 : -1];
typedef char _rrfs_check_obs_rx_size[sizeof(rrfs_obs_rx_t) == 6u ? 1 : -1];
typedef char _rrfs_check_decision_size[sizeof(rrfs_decision_t) == 13u ? 1 : -1];

/*
 * Required WebAssembly exports (plus linear memory export "memory"):
 *   rrfs_buf_ptr()         -> linear-memory offset of >= 512-byte scratch buffer
 *   rrfs_init(hello_len)   -> 0 (ok), >0 (initial Decision byte len), <0 (abort)
 *   rrfs_on_obs(obs_len)   -> 0 (no decision), >0 (Decision byte len), <0 (stop)
 */
int32_t rrfs_buf_ptr(void);
int32_t rrfs_init(int32_t hello_len);
int32_t rrfs_on_obs(int32_t obs_len);

#endif /* RRFS_WASM_H */
