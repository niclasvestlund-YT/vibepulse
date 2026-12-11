# Using your own art

Ateljé uses `../art-niclas/` by default and `../art-open/` with `ATELJE_ART=open`. To use your own, make a folder (this one is
git-ignored, or use any path) and point `ATELJE_ART_DIR` at it, or pass `--art-dir` to `firmware/build.py`.

| File | Needed | Used for |
|---|---|---|
| `atelje-stage.png` | yes | 1024x312 stage behind the three figures on the home page, and the source of every motion frame |
| `atelje-light-stage.png` | no | light-theme variant; `host/make_open_art.py` shows how the open set makes one |
| `profile.json` | recommended | figure outlines: `claude_outline`, `codex_contour`, `silhouettes` (see `art-open/profile.json`) |
| `logos/<key>.png` | no | white-on-transparent service marks; keys `claude`, `codex`, `grok`, `openai`, `openrouter`, `github`, `vercel`, `elevenlabs` |
| `logos/<name>-wordmark-dark.png`, `-light.png` | no | wordmarks for `openrouter`, `vercel`, `elevenlabs` |

The motion code expects the three figures roughly where the open set has them:

* left figure on two feet inside x 45 to 343, feet near y 270, eyes centred at (140, 145) and (247, 145);
* middle figure inside x 356 to 675, resting near y 281;
* right figure a ball centred at (830.5, 170.5) with radius about 108, eyes inside (796, 115, 848, 181) and (847, 93, 899, 157).

Easiest start: copy `art-open/`, edit `host/make_open_art.py` or paint over its stage, and regenerate the
outlines. Missing logos fall back to neutral placeholders. If you use a third-party mark or character, check its
owner's brand guidelines first.
