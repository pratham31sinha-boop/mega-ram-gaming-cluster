# Security Guide — MEGA RAM GAMING CLUSTER

## 1. Never Expose Cluster or RDP Ports to the Public Internet

- **Coordinator (`19000/tcp`)**, **Node (`19101/tcp`)**, **NBD (`10809/tcp`)**, **HTTP Monitor (`18080/tcp`)**, and **RDP (`3389/tcp`)** must **only** listen on loopback (`127.0.0.1`) or a private encrypted overlay network such as **WireGuard** (`10.10.0.0/24`) or a private VPC subnet.
- Note that the **NBD protocol (`10809/tcp`)** is plaintext unless tunneled over WireGuard/SSH or `nbd-client` TLS (`-b` / certs). Always bind `nbd-server` / `megaram --nbd-host` to `127.0.0.1`!

## 2. Mandatory Cluster Shared Secret (`MEGARAM_SECRET`)

`megaram` frames support a **16-byte HMAC-SHA256 authentication tag** (`auth_tag`) over every frame header and payload alongside CRC32 integrity verification.

Generate a strong secret on the main host and distribute securely to nodes (`chmod 0600 /etc/megaram/megaram.env`):
```bash
openssl rand -hex 32
```
Without matching `MEGARAM_SECRET` values, unauthorized hosts cannot register as memory nodes, inject poisoned pages, or read swapped process memory.

## 3. Credentials & Repository Hygiene

- **Never commit** `.env`, `megaram.env`, GitHub PATs, SSH keys, TLS private keys, or OS passwords into git.
- `.gitignore` excludes `*.env`, `.env`, `.runtime/`, and `/var/backups/`.
- Use strong OS passwords (`passwd`) and **Network Level Authentication (NLA)** / SSH key + WireGuard tunnels for RDP.
- Do not disable UFW/Windows Firewall or `AllowRootLogin`.

## 4. Privilege & Kernel Surface

- `megaram` coordinator, nodes, HTTP monitor, and `PagedArena` run as unprivileged userspace processes.
- Kernel `nbd` swap (`scripts/start_network_swap.sh`) requires `root` and explicit administrator confirmation because memory exhaustion over network swap carries kernel deadlock risks.
- Do **not** set `vm.unprivileged_userfaultfd=1` globally on multi-tenant hosts unless specifically required, as it expands kernel use-after-free exploitation surface.
