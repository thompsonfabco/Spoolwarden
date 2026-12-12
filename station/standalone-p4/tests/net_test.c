#include "net_policy.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

int main(void)
{
    net_origin_t o = {0};
    assert(net_parse_origin("https://192.168.0.10:7912/", &o));
    assert(!strcmp(o.host, "192.168.0.10") && o.port == 7912);
    assert(net_parse_origin("local-hub.lan", &o) && o.port == 443);
    const char *bad[] = {
        "", "https://", "http://hub", "hub:65536", "hub:0", "hub:", "a?b", "hub/user",
        "https://user@host", "https://a\r\nX:1", ".host", "example..org", "https://host/path",
    };
    for (size_t i = 0; i < sizeof(bad)/sizeof(*bad); ++i) assert(!net_parse_origin(bad[i], &o));
    assert(net_path_ok("/api/station/p4/v1/events?after=307"));
    assert(!net_path_ok("/api/station/../admin"));
    assert(!net_path_ok("/api/station/%2e%2e/admin"));
    assert(!net_path_ok("/api/station/event\r\nX: y"));
    assert(!net_path_ok("/api/stations/x"));
    assert(!net_path_ok("https://example.org/api/station/p4/v1/session"));
    assert(net_token_ok("A_long-token123456"));
    assert(!net_token_ok("a_long_token\r\nHeader: val"));
    assert(!net_token_ok("tiny"));

    // Generated from the reviewed server Python functions, including leading zeros.
    uint8_t pin[32], bytes[32];
    char secret[65], nonce[65], code[7], commit[65];
    memset(pin, 0x45, 32);
    memset(bytes, 0x01, 32);
    net_hex(bytes, secret);
    memset(bytes, 0x23, 32);
    net_hex(bytes, nonce);
    assert(net_commitment(secret, commit));
    assert(!strcmp(commit, "3633b0e1855c183d16a5e1f347150bcc6a0d22cb45a58b76917e316ce35d4de3"));
    assert(net_code(pin, secret, nonce, code) && !strcmp(code, "001534"));
    pin[1] ^= 1;
    assert(net_code(pin, secret, nonce, code) && strcmp(code, "001534"));
    assert(!net_code(pin, secret, "a", code));
    net_erase(secret, sizeof(secret));
    for (size_t i = 0; i < sizeof(secret); i++) assert(!secret[i]);
    puts("network policy and pairing vectors passed");
}
