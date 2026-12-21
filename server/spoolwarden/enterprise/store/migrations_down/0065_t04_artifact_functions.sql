-- Undo of 0065_t04_artifact_functions.sql
DROP TRIGGER artifact_chunk_immutable ON production.artifact_chunk;
DROP TRIGGER artifact_blob_immutable ON production.artifact_blob;
DROP FUNCTION production.keep_artifact_payload();
DROP FUNCTION api.production_blob_chunk(text,integer);
DROP FUNCTION api.production_upload_discard(uuid);
DROP FUNCTION api.production_upload_publish(uuid);
DROP FUNCTION api.production_upload_read_chunk(uuid,bigint);
DROP FUNCTION api.production_upload_put_chunk(uuid,bigint,bytea);
