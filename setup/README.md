# Set up a new host Mac

One script sets up a new Mac as the host. You don't need an AI agent or any tokens, and it is
safe to run again.

## What you need

- The new Mac (Apple Silicon), signed in to your user account.
- The old host connected by a Thunderbolt cable (or on the same network), with
  **Remote Login** on: System Settings > General > Sharing.
- An APFS drive if the models won't fit on the internal disk (about 1 TB).
- A Hugging Face token, but only if you download instead of copying.

## Run it

```bash
git clone https://github.com/anlanglu/local-ai-host ~/repos/local-ai-host
cd ~/repos/local-ai-host/setup
```

Then pick one:

```bash
# Copy everything from the old host (most common). Use the old host's address.
./new-host.sh --ram 256 --copy-from anlanglu@169.254.12.162

# Same, with the models on an external drive
./new-host.sh --ram 256 --copy-from anlanglu@169.254.12.162 --data-dir /Volumes/Models/local-ai

# No old host: download from Hugging Face
./new-host.sh --ram 256 --download

# See what would happen first (changes nothing)
./new-host.sh --ram 256 --copy-from anlanglu@169.254.12.162 --check
```

`--ram` is the new Mac's memory in GB. It asks for your password a few times (Homebrew, the old
host) and once to log in to Tailscale. Copying 1 TB over Thunderbolt takes about half an hour to
an hour.

## If something fails

Run the same command again. It skips what is done and carries on. The log is
`~/.local_ai/logs/setup.log`.

## More options

```bash
./new-host.sh --ram 128 --copy-from ... --skip video,comfy      # leave out heavy parts
./new-host.sh --ram 256 --copy-from ... --models my-models.txt  # chat models: one HF link per line
./new-host.sh --ram 256 --copy-from ... --place comfyui=/Volumes/B/local-ai   # one folder elsewhere
./new-host.sh export /Volumes/T7/local-ai-export      # on the OLD host: copy to a drive instead
./new-host.sh --ram 256 --copy-from /Volumes/T7/local-ai-export   # then, on the new Mac
./new-host.sh move comfyui /Volumes/B/local-ai        # move a folder later
./new-host.sh --help                               # everything else
```

## When it's done

The new host starts with no access: new admin key, no user keys, fresh Tailscale.

1. Make your key and try it: `cd ~/repos/local-ai-host && ./local-ai-router.sh key add <you>`
2. Point the website at the new host (the script prints this line with the right URL):
   `setup/set-host-url.sh https://<new-host>.ts.net --push`
   (pushing needs GitHub access on that Mac; any computer with the three repos works too)
3. Give everyone a new key (`./local-ai-router.sh key add <name>`); they rerun the installer.
4. On the old host: stop the services, turn off Funnel, remove it from Tailscale.
