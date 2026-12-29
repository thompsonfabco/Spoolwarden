-- Undo of 0057_t04_devices.sql
DROP TABLE devices.connector_token;
DROP TABLE devices.connector_client;
DROP TABLE devices.overview_layout;
DROP TABLE devices.endpoint_pin;
DROP TABLE devices.reader_config;
DROP TABLE devices.reader_seen;
DROP TABLE devices.reader_token_counter;
DROP TABLE devices.reader_token;
DROP TABLE devices.pc_sync_binding;
DROP TABLE devices.station_request;
DROP TABLE devices.pairing_spent_code;
DROP TABLE devices.pairing_invite;
DROP TABLE devices.paired_device;
DROP TABLE devices.hub;
DROP SCHEMA devices;
