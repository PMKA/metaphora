# Running Metaphora on Proxmox

A common layout: music lives on a NAS share, Navidrome runs in an LXC, and Metaphora runs in
Docker (in a VM, or in an LXC with Docker). File-change notifications don't cross network
mounts, so Metaphora polls its inbox and asks Navidrome to rescan after each import.

## 1. Mount the share on the Proxmox host

NFS, in `/etc/fstab` on the host:

```
nas.lan:/volume1/music  /mnt/pve/music  nfs  defaults,_netdev  0  0
```

SMB/CIFS, mapping file ownership to the uid that unprivileged containers see as 1000
(host uid 101000 with the default id map):

```
//nas.lan/music  /mnt/pve/music  cifs  credentials=/root/.smb-music,uid=101000,gid=101000,file_mode=0664,dir_mode=0775,_netdev  0  0
```

Then `mount -a`. Make an inbox folder next to the library, for example
`/mnt/pve/music-inbox`. It can be on the same share or anywhere else: imports are copied
to a temporary file inside the destination folder and renamed into place, so Navidrome never
sees a half-written file.

## 2. Bind it into Navidrome's LXC, read-only

```sh
pct set <navidrome-ctid> -mp0 /mnt/pve/music,mp=/music,ro=1
```

In Navidrome, turn the periodic scan down or off if you like; Metaphora triggers a scan
after imports.

## 3. Give Metaphora read-write access

**Docker in an LXC:**

```sh
pct set <docker-ctid> -mp0 /mnt/pve/music,mp=/mnt/music
pct set <docker-ctid> -mp1 /mnt/pve/music-inbox,mp=/mnt/music-inbox
```

**Docker in a VM:** mount the same share inside the VM (NFS or CIFS as above, without the
LXC uid offset).

Then in `.env`:

```
MUSIC_DIR=/mnt/music
INBOX_DIR=/mnt/music-inbox
PUID=1000
PGID=1000
```

`PUID`/`PGID` are the user and group that own the music files as the container sees them.
Imported files are created as that user.

## 4. Paths must agree

Metaphora talks to Navidrome only through its API, so the library doesn't need the same path
in both containers. It only needs to be the same share.

## Checks

- `docker compose exec metaphora touch /music/.metaphora-test && rm /music/.metaphora-test`
  confirms write access.
- In the UI, the Imports tab shows each file and where it went. Files without title,
  artist or album tags are moved to `_needs_tags` in the inbox.
