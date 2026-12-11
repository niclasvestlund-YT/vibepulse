# The original art set (default, not MIT)

The stage artwork used in the original build and in the reel:

* `atelje-stage.png`: 1024x312 studio picture with the three characters (a clay crab-like figure, a glass
  cloud and a white ceramic ball). The idle-motion frames (lean, blink, head turn) are cut from it.
* `atelje-light-stage.png`: the same stage for the light theme (the ball is black lacquer).

The motion code in `host/` contains the outlines and eye positions that belong to exactly these images, so no
`profile.json` is needed here.

**Licence: see [LICENSE](LICENSE). This folder is not MIT.** The stage scene and photo are © Niclas Vestlund for
personal, non-commercial use. The characters are based on the Claude Code, Codex and Grok mascots and brands, which
belong to Anthropic, OpenAI and xAI respectively; they are included for personal, non-commercial use only, and this
project is not affiliated with or endorsed by them. If you want a build that is entirely free and MIT, run with
`ATELJE_ART=open`. The images carry no EXIF or other metadata (stripped before publishing).
