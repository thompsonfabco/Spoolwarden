-- kind: expand
-- Webhook and other service-side checks ask whether the caller's project and pool scope covers a project.
-- The scope function was granted to the owner role only; the service and web roles may now ask it about
-- their own session (it answers a boolean from the caller's own scope and reveals nothing else).

GRANT EXECUTE ON FUNCTION ctx.production_gateway_scope_match(text, text, text) TO sw_service_r, sw_service_w, sw_web_r;
