# Your artwork goes here

This folder is intentionally empty. Everything in it is ignored by git.
Without it the renderer uses neutral placeholders (see `host/demo_art.py`).

Set `ATELJE_ART_DIR` to use a different folder.

| File | Used for |
|---|---|
| `atelje-stage.png` | 1024x312 photograph or illustration shown behind the three agent figures on the home page |
| `atelje-light-stage.png` | optional light-theme variant of the same stage |
| `logos/<key>.png` | white-on-transparent mark per service. Keys: `claude`, `codex`, `grok`, `openai`, `openrouter`, `github`, `vercel`, `elevenlabs` |
| `logos/<name>-wordmark-dark.png`, `<name>-wordmark-light.png` | wordmarks for `openrouter`, `vercel`, `elevenlabs` |

The firmware photo-motion atlas (`host/atelje_atlas.py` and the `atelje_*` figure classes) cuts frames out of
`atelje-stage.png` at hard-coded coordinates, so it only works with a stage photograph laid out like the
author's: three figures centred at about x = 192, 512 and 832. The placeholder stage in `demo_art.py` is not
suitable input for it.

Check the owner's brand guidelines before you use any third-party mark.
