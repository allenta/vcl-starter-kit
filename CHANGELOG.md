- ?
    + Upgrade to Varnish Enterprise 6.0.18r10.
    + Add a reference to `std.pairsort()`, available since 6.0.18r10, as a method for `Cookie` normalization when whitelisted cookies are used for caching key generation (through `req.http.X-Varnish-Hash-Extra` or directly using `hash_data()`).
    + Stop using `bodyaccess.len_req_body()` check after calling `std.cache_req_body()`, documenting error conditions caching request bodies are unrecoverable.
    + Replace the `bodyaccess` VMOD with `xbody`, which adds request-body hashing useful for logging and troubleshooting.

- 2026.11.0 (2026-11-30):
    + Upgrade to Varnish Enterprise 6.0.18r9.
    + Upgrade to Go 1.27.4.
    + Sync with built-in VCL changes in Varnish Enterprise 6.0.18r5.
    + Document why HFM objects are not used after failed calls to `save_backend_request`.
    + `std.tolower()` replaced with `.lower()`, available since Varnish Enterprise 6.0.18r7.
    + Add `sharding` option to `replication-cluster.vcl`, available since Varnish Enterprise 6.0.18r9.

- 2026.08.0 (2026-08-24):
    + Add proposal of a Go-based end-to-end testing skeleton.
    + Upgrade to Varnish Enterprise 6.0.18r4.
    + Upgrade to Go 1.27.0.
    + Improve condition used to identify ESI responses during `vcl_deliver`: `resp.http.X-Varnish-Esi` vs. `obj.can_esi && resp.do_esi`.
    + Add support for purging using compound-expressions of Ykeys (supported since 6.0.18r1).
    + Add `route` query parameter to the Varnish flushing URL, allowing to target specific routes instead of flushing everything.
    + Add support for cacheable [QUERY](https://www.rfc-editor.org/info/rfc10008/) requests.
    + Add `X-Varnish-Debug-Hash-Data` header mimicking Akamai's `X-Cache-Key`.

- 2026.05.0 (2026-05-08):
    + Add proposal of a VTC-based end-to-end testing skeleton.
    + Synchronize with latest changes in built-in VCL (6.0.17r3).
    + Use `.tls`-prefixed aliases in backend definitions (supported since 6.0.17r3).

- 2026.04.0 (2026-04-15):
    + Initial public release.
