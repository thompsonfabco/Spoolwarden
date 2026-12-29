# Spoolman-compatible API

Your Hub keeps its own inventory. Other tools on your home network that already talk to Spoolman (Home Assistant,
OctoPrint, label tools) can talk to the Hub the same way, on the same address and port (7912) that your printers use.
You decide which tools may do so, one address at a time, in the Hub console under **Settings**, **Inventory**,
**API clients**. A tool that is not on the list is refused. The port is never open to the internet and does not serve a
web page.

These tools send no credentials, so this address list is the access control. Anything at an address on the list
can use the API, whatever program sends the request, so list only addresses you trust.

## Who may use it

- A tool listed as **Read only** can read everything in the table below and change nothing: any write is refused
  and nothing is stored.
- A tool listed as **Read and write** can also write everything in the table.
- Every new tool starts as **Read only**, and each needs a name. Changing a tool to **Read and write** is a separate
  step, made with **Change role** in the Hub console, or with `sudo spoolwarden inventory api-clients role ADDRESS read-write` at the Terminal.
- Only addresses inside your home network (the Hub's home network setting) can be added.
- A printer's address keeps its own rules: it may read, report usage, and (when you allow printer edits) change a
  spool. If the same address is also listed as a client, the client role adds to that: a read entry lets it read all
  of the table, and a read-write entry lets it write all of it, but only when the entry is for the printer's exact
  address. A network entry never lets a registered printer write; a printer gets full write only through a read-write
  entry for its exact address. Other tools inside a read-write network entry may write.
- The phone app and the web app show the names and roles on the list, not the addresses, and open the Hub console to
  change it.

## What is served

| Group | Read (all listed tools) | Write (read-write tools) |
|---|---|---|
| Spools | `GET /spool` with filters, `sort`, `limit`, `offset`; `GET /spool/{id}` | `POST /spool`, `PATCH /spool/{id}`, `PUT /spool/{id}/use` (by weight or by length), `PUT /spool/{id}/measure` (the remaining weight from a weighing); `DELETE` archives the spool |
| Filaments | `GET /filament` with filters, `GET /filament/{id}` | `POST`, `PATCH`; `DELETE` only when nothing uses it |
| Vendors | `GET /vendor`, `GET /vendor/{id}` | `POST`, `PATCH`; `DELETE` only when nothing uses it |
| Lookups | `GET /location`, `GET /material`, `GET /lot-number` | none |
| Extra fields, settings | `GET /field/{entity}`, `GET /setting/{key}` | `POST /field/{entity}/{key}` (add or rename a field); `POST /setting/currency` only |
| Service | `GET /info`, `GET /health` | none |
| Live events | the spool, filament and vendor event streams | none |

List filters work as in Spoolman v0.27: several values separated by commas, a value in double quotes must match
exactly (same case), any other text matches when the field contains it (any case), and an empty value matches records
that have none. Sort takes several fields (`filament.name:asc,id:desc`), empty values come last.

Live events: connect to the spool, filament or vendor event stream and you are told when a record is added, changed or
deleted through this port. Changes made elsewhere (the Hub's own pages, the phone app, the command line) are not
announced on these streams; a tool that must see them reads the list again.
A tool that is removed from the list is disconnected, at the latest before the next event.

## What is not offered

The Spoolman web page, backups and exports, the external filament database, labels and print presets, other settings
than the currency, deleting an extra field, and renaming a location. Requests for these operations return HTTP 404.

Trying to change the type of an existing extra field with `POST /field/{entity}/{key}` returns HTTP 400.
The field keeps its original type.

There is no access from outside your home network, and no write from an unlisted or read-only tool.

## Differences you may notice

- Weights are kept consistent (the same rules as the rest of the Hub): a spool can never have used more than its
  initial weight, so a used weight above the initial weight is stored as the initial weight and the remaining weight
  as 0. The answer to the write shows the stored values.
- Tags: the NFC tag of a spool is stored in the extra field `nfc_id`. A tag lookup compares tags in the Hub's own
  normal form and answers 409 when the same tag is on two active spools. A write that puts a tag on a second spool is
  not refused; the lookup is where the clash shows.
- "Delete" on a spool archives it (the Hub never deletes a spool). The archived spool still answers when asked for by
  its id, and an event of type "deleted" is sent. Filaments and vendors are deleted only when nothing uses them; one
  that is in use answers 409 with the number of records using it.
- A write that names a field the Hub does not store is accepted and the field is ignored.
- The currency must be a three-letter capital code.
- More than 240 writes a minute from one address are answered with 429.
- `GET /info` answers with a fixed name (`Spoolwarden inventory`, not the Hub's display name) and the Spoolman API version it implements (0.27.0), not the Hub's own version: clients that branch on the version then work.
- In Spoolman, a vendor id filter of `-1` means "no vendor"; here it matches nothing. Spoolman's filament colour
  filter finds similar colours; here `color_hex` matches text the same way as other text filters.

## What was checked

The answers were recorded from Spoolman v0.27.0 and compared with the Hub's. The comparison checks the status, the
total count, the record ids and field names, the weights, the lookup lists and the extra field keys; it does not
compare every other value of a record or the words of error answers. Not recorded: the answers of an archived spool
filter other than `allow_archived`, the filters and sort on fields not listed in the contract file, errors on very
large numbers, and the events sent for changes made through the Hub's own pages (only changes made through this port
are announced).

## At the Terminal

```bash
sudo spoolwarden inventory api-clients list
sudo spoolwarden inventory api-clients add 192.168.1.40 --name "Home Assistant"
sudo spoolwarden inventory api-clients role 192.168.1.40 read-write
sudo spoolwarden inventory api-clients remove 192.168.1.40
```

`add` takes an address or a private network (such as `192.168.1.0/24`) and always starts the tool as read only.

The Hub's own printers and the Klipper compatibility switch are described in [Klipper printers](klipper.md). The
settings that guard this port are in [Security settings](security-settings.md).
