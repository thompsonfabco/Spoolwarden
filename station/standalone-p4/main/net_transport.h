#pragma once
#include "net.h"
#include "net_policy.h"

typedef struct {
    net_origin_t hub;
    uint8_t pin[32];
    char token[129];
    uint32_t generation;
} net_peer_t;

// Each request gets an immutable credential snapshot. Forget or reconfiguration
// invalidates it, including callbacks still receiving a response.
bool net_peer_snapshot(net_peer_t *peer);
bool net_generation_current(uint32_t generation);
int net_pair_exchange(net_peer_t *peer, bool first_contact, const char *path,
                      const char *body, char *out, size_t cap);
