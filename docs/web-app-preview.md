# Web app chat live preview (server half)

The chat in the web app can run renderable code blocks (HTML, SVG, JavaScript,
Python) inline. The code is written by a model, so it runs in a sandboxed
frame that holds nothing but that block's code.

## Pieces

- `app/web/preview/sandbox.html`: one self-contained page. `flutter build web`
  copies everything under `app/web/` verbatim, so it lands in the web manifest
  and is served at `/app/preview/sandbox.html`.
- `sonder_runtime/interfaces/http/web_app.py`: `SANDBOX_HEADERS`, used for the
  exact manifest path `preview/sandbox.html` (`SANDBOX_RELPATH`); the app's own
  `SECURITY_HEADERS` gain only `frame-src 'self'`.

## Threat model

- The app embeds the page as `<iframe sandbox="allow-scripts">` and the page's
  own CSP carries `sandbox allow-scripts`, so it has an opaque origin even if
  opened top-level: no cookies, no `localStorage`, no app token, no access to
  the parent DOM, no same-origin fetches to the Sonder API (requests from an
  opaque origin are cross-origin and carry no credentials).
- No `allow-same-origin`, `allow-top-navigation`, `allow-popups` or
  `allow-forms` anywhere.
- The page accepts exactly one `sonder-preview-run` message per load, and only
  from its parent (`event.source` check); code over 512 KiB is refused. The
  parent reloads the frame for every re-run.
- Frame to parent messages carry only a type plus a number or a short string
  (`sonder-preview-ready`, `sonder-preview-size` with `height`,
  `sonder-preview-error` with `message`). No HTML from the frame is rendered by
  the app.
- Previewed code can still use the network allowed by the page CSP:
  `connect-src` is `https://cdn.jsdelivr.net` only (Pyodide runtime and
  packages); scripts and styles may load from jsdelivr, unpkg and cdnjs, fonts
  from Google Fonts, images and media only from `data:` and `blob:`. There is no
  `https:` wildcard. Code can therefore not exfiltrate to an arbitrary host
  through fetch, images or forms.
- Path match is exact (no prefix, no case folding, no `//`): anything else
  keeps the app headers with `X-Frame-Options: DENY`.

## Python

Python runs in Pyodide 314.0.8 (pinned in `sandbox.html`), loaded from
`https://cdn.jsdelivr.net/pyodide/v314.0.8/full/`. The first run downloads about
10 MB (more with packages such as matplotlib); an offline or air-gapped server
cannot run Python previews. `matplotlib` figures are rendered with the AGG
backend and shown as PNG images when `plt.show()` is called.

## Protocol

parent to frame: `{type:'sonder-preview-run', lang:'html'|'svg'|'js'|'python', code:string}`
(aliases `htm`, `xhtml`, `javascript`, `mjs`, `py`, `python3` are accepted).

frame to parent: `{type:'sonder-preview-ready'}`,
`{type:'sonder-preview-size', height:int}`, `{type:'sonder-preview-error', message:string}`.
