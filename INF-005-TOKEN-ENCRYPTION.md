# INF-005 — Provider-token encryption

**Status:** Implemented. Live PostgreSQL and the SQLite rollback copies use
`enc:v1:` Fernet ciphertext for provider tokens.

## What is encrypted

- `connection.page_token`
- `connection.user_token`
- `connection.refresh_token`
- `pending_login.user_token`
- `pending_login.pages_json` (contains Page tokens)
- `app_state.pending_youtube` (contains an access/refresh token)

Not encrypted:

- password hashes and session/reset token hashes (already one-way),
- post captions, media, analytics, audit details,
- CSRF tokens.

## Key custody

The server key is outside the app folder:

```text
~/.config/socreeel/token.key    mode 0600
```

The first line is the active Fernet key. Extra lines are old keys during a
rotation; `MultiFernet` tries the active key first and can still read old
values.

The passphrase-encrypted off-host copy is created by you:

```bash
cd /home/prateekdwivedi/personal-poster
python3 key_backup.py export
```

It asks for a passphrase twice (never echoed, never in shell history) and writes:

```text
~/pCloudDrive/SocReel-Backups/token-key-<fingerprint>-<timestamp>.enc
```

Store the passphrase separately from pCloud. If the key and passphrase are
both lost, reconnect the social accounts; posts and media are not lost.

Verify that the saved passphrase opens the file (it never prints the key):

```bash
python3 key_backup.py check ~/pCloudDrive/SocReel-Backups/token-key-*.enc
```

The backup on 2026-11-15 19:18 was verified structurally: kind
`socreeel-token-key`, version 1, 16-byte salt, valid Fernet token shape,
fingerprint `90cee4fd2592` matching the server key, and no plaintext key
inside the file. pCloud reports mode `0644` on the FUSE mount; the file is
already passphrase-encrypted, so protect the pCloud account itself.

Restore after a disk loss:

```bash
python3 key_backup.py import /path/to/token-key-....enc
```

Use `--force` only when replacing an existing key file.

## Why the key is not in `.env`

`.env` is copied into backups and is easy to expose. The key lives in a
separate `0600` file outside the repo, so a database dump alone does not unlock
the tokens.

## Rotation

1. Generate a new Fernet key.
2. Put it on the first line of `token.key`; keep the old key on later lines.
3. Restart the service.
4. Run a re-encrypt pass:
   ```bash
   python3 encrypt_tokens.py
   ```
5. Remove the old line after every row is re-encrypted and verified.

`MultiFernet` reads old values during the overlap. Do not remove the old key
before the re-encrypt pass.

## Verification

```bash
python3 encrypt_tokens.py --check
```

Expected:

```json
{"ok": true, "plaintext_values": 0, "fingerprint": "..."}
```

After the live switch, every connection was checked by decrypting the stored
ciphertext and comparing hashes with the pre-encryption SQLite snapshot. All six
matched exactly.

## SQLite rollback copies

`data.sqlite` and `backups/*.sqlite` were encrypted in place with the same key.
Rollback still works with this code and the key file. If the key is lost, the
rollback copy can be used but the social accounts must be reconnected.

## Limits

- Someone who can read both the database **and** the key file can read the
  tokens. Encryption protects dumps and off-host copies, not a full host
  compromise.
- The key is not in a TPM, HSM, or hardware token.
- Old PostgreSQL dumps were removed from pCloud; the only current dump is
  encrypted-state.
- The passphrase-encrypted key backup file is only as strong as the passphrase.
  Use a long phrase, at least 12 characters.
- pCloud may not preserve Unix mode `0600`; protect the pCloud account.
- Key rotation requires a deliberate overlap window.

## Tests

- Ciphertext is stored, while `load_connection` and `list_accounts` return
  plaintext.
- Existing plaintext rows are encrypted once and the operation is idempotent.
- Pending login and pending YouTube payloads round-trip.
- External login access/refresh tokens round-trip.
- Passphrase export/import round-trips and rejects a wrong passphrase.
