# Demo captures (WSL)

The documentation demo runs the real Textual UI with fixed fictional EC2/EMR data and an in-memory shell.
It does not create AWS clients, discover local SSH keys, start SSH/SSM processes, or execute typed commands.
Save and Delete use a temporary configuration file that is removed on exit; your saved connections are not loaded.
The public addresses use the documentation-only `192.0.2.0/24` range.

From WSL, in this repository (for example `/mnt/e/git/michiel-projects/aws-ssh`):

```bash
# Use a separate Linux environment; leave the Windows .venv alone.
export UV_PROJECT_ENVIRONMENT=.venv-demo
export UV_CACHE_DIR=.demo-cache/uv
uv sync --frozen --no-dev --python 3.14

# Explore and capture manually. Right-click instances to open the context menu.
.venv-demo/bin/python -m tools.demo

# Recreate the five portable SVG/PNG screenshots without recording the tour.
bash tools/capture-demo.sh --screenshots-only
```

For all screenshots plus an asciinema recording and a GIF:

```bash
# One-time Ubuntu prerequisites, if missing (uv is also required).
sudo apt install curl

bash tools/capture-demo.sh

# Replay locally; uploading is not required.
gzip -dc docs/images/demo.cast.gz | .demo-cache/bin/asciinema play -
```

The capture script downloads pinned versions of [asciinema](https://docs.asciinema.org/), [agg](https://docs.asciinema.org/manual/agg/),
[resvg/usvg](https://github.com/linebender/resvg), [Scour](https://github.com/scour-project/scour),
and [Fira Code Nerd Font](https://github.com/ryanoasis/nerd-fonts)
into the ignored `.demo-cache` directory.
It records a scripted tour at 132 × 42 characters, exports SVGs and PNGs, and converts the recording to a GIF.
The repository includes a compressed recording for offline playback; the larger raw `.cast` remains local and is ignored by Git.
The tour starts by typing `uvx aws-ssh-utils` at a simulated prompt, then browses every EC2 row before connecting.
The first connection shows three attempts before succeeding with an SSH key; the second shows SSH failing and SSM connecting successfully.
Python startup time is trimmed before the prompt. Pauses on connection attempts, highlighted actions, and dialogs remain intact.
GIF export preserves pauses of up to five seconds.
Published SVGs contain vector outlines for text and icons, so they scale cleanly without requiring fonts or network access.
The PNGs are rendered from those same SVGs. Text in the outlined SVGs is no longer selectable.
Raw, font-dependent Textual exports stay in `.demo-cache/screenshots` as intermediate files.
Re-running the script replaces only these generated demo captures. Nothing is uploaded.

To publish a new recording, link the WSL installation to your asciinema account and upload explicitly:

```bash
.demo-cache/bin/asciinema auth --server-url https://asciinema.org
# Open the printed link and sign in, then upload:
.demo-cache/bin/asciinema upload --server-url https://asciinema.org --visibility unlisted \
  --title 'AWS SSH Utils - guided demo' docs/images/demo.cast
```

Update the recording URL and its `.svg` preview URL near the top of the [README](../README.md) with the returned URL.
GitHub does not allow an inline JavaScript player; a linked image opens the hosted player.
Uploads from an unlinked CLI expire after seven days, so complete the account-linking step for permanent README links.

Additional views: [context menu](images/context-menu.png), [save options](images/save-options.png),
and [EMR browser](images/emr.png). Edit the fixtures and tour in [tools/demo.py](../tools/demo.py) to change the example.
