# Web app chat live preview (server half)

The chat in the web app shows renderable code blocks (HTML, SVG, JavaScript,
Python) two ways. The code is written by a model, so it never runs without a
click.

- **Zero-click static render.** HTML and SVG blocks auto-show as a static,
  script-free `sandbox=""` srcdoc frame (client side). The frame inherits the
  app's CSP, which blocks external images, styles, fonts and frames, but not
  browser link hints: `<link rel=prerender|dns-prefetch|preconnect>` still
  cause cross-origin requests and DNS lookups from a `sandbox=""` frame
  (verified in Edge and Chrome 158). So the client first parses the code
  with an inert `DOMParser` and removes `link`, `meta`, `base`, `form`, frame,
  object and script elements and every non-`data:` resource URL, then sets
  `srcdoc`. One pass is not enough, because re-parsing the serialised output
  can turn text into live elements (mutation XSS, mXSS): the sanitizer
  repeats parse, clean, serialise until the output is stable (at most 4
  passes) and otherwise shows no static view (a fixed notice to press Run).
  Links are inert: `href`/`xlink:href` on `a`/`area` are always dropped
  (a `#x` in an `about:srcdoc` frame resolves against the app URL), and SVG
  animation elements (`set`, `animate`, ...) are removed so they cannot
  rewrite one. Same-origin GETs to the Sonder server remain possible from
  the static view: CSS `url()` and `@import`, and SVG presentation
  attributes such as `fill`, `filter`, `mask`, `clip-path` and `marker-*`
  (`img-src`/`style-src 'self'`). The frame has an opaque origin, so these
  are cross-site requests (`Sec-Fetch-Site: cross-site`): measured in Chrome
  and Edge 158, cookies with SameSite Lax, Strict or unset are not sent,
  SameSite=None cookies are. The Sonder server sets no cookies. Nothing
  reaches another origin.
- **Run.** Only after the user presses Run does the client load
  `preview/sandbox.html` and post the code to it. Run is the user's consent to
  run the model's code. SVG `<script>` elements run under Run too: SVG is not
  harmless.

## Pieces

- `app/web/preview/sandbox.html`: one self-contained page. `flutter build web`
  copies everything under `app/web/` verbatim, so it lands in the web manifest
  and is served at `/app/preview/sandbox.html`.
- `sonder_runtime/interfaces/http/web_app.py`: `SANDBOX_HEADERS`, used for the
  exact manifest path `preview/sandbox.html` (`SANDBOX_RELPATH`); the app's own
  `SECURITY_HEADERS` gain only `frame-src 'self'`.

## Threat model

What Run isolates from the app:

- The app embeds the page as `<iframe sandbox="allow-scripts">` and the page's
  own CSP carries `sandbox allow-scripts`, so it has an opaque origin even if
  opened top-level: no cookies, no `localStorage`, no app token, no access to
  the parent DOM, no credentialed calls to the Sonder API (requests from an
  opaque origin are cross-origin and carry no credentials).
- No `allow-same-origin`, `allow-top-navigation`, `allow-popups` or
  `allow-forms` anywhere.
- The page accepts exactly one `sonder-preview-run` message per load, and only
  from its parent (`event.source` check); code over 512 KiB is refused. The
  parent reloads the frame for every re-run.
- Frame to parent messages carry only a type plus a number or a short string
  (`sonder-preview-ready`, `sonder-preview-size` with `height`,
  `sonder-preview-error` with `message`, `sonder-preview-wheel` with `dy`). No
  HTML from the frame is rendered by the app.
- The only thing the frame can do to the chat is scroll it: a `dy` is accepted
  only from the frame's own window, only as a finite non-zero number, clamped
  to +-1000 px, and applied to the nearest vertical scrollable above the frame
  (the chat in the main transcript, or the agent and work-run lists where
  `ConversationContent` is used), which clamps to its own extents. Running code
  can send it at will (it can post any message), so it can scroll that list up
  or down, and nothing more.
- The on-screen rule: the parent applies a `dy` only while the frame is really
  on screen. Its box must be laid out, it must not be a kept-alive (off-stage)
  child of the list, its rectangle must overlap the scrollable's viewport, and
  the scrollable's physics must accept user scrolling, as for a real wheel. A
  genuine forward always comes from a frame under the pointer or holding
  focus, so this costs nothing legitimate. Without it, a run scrolled out of
  view (kept alive, see below) could post `dy` in a timer and hold the chat in
  place: every applied step stops the reader's own scroll, drag or "Latest"
  animation. For the same reason a step is also dropped for 400 ms after Flutter
  last saw the user's own pointer activity on the chat (a frame under the pointer
  gets none, so this costs nothing legitimate). While the frame is visible, hostile code can still cancel
  in-flight scroll animations and drags and toggle the transcript's
  auto-follow, by scrolling.
- A scripted run is kept alive while it scrolls out of the list (so scrolling
  back shows the same run, not a rebuilt item that lost it). The cost: an
  off-screen run keeps using CPU, timers and audio until Hide, a chat switch or
  a reload, and every run that stays alive keeps its memory.
- Path match is exact (no prefix, no case folding, no `//`): anything else
  keeps the app headers with `X-Frame-Options: DENY`.

What Run does NOT prevent: the running code can reach the network.

- The CSP has no navigation directive, and `allow-scripts` enables automatic
  features, so the code can navigate its own frame (`location = ...`, meta
  refresh) to any URL, carrying data in the URL. That sends whatever the code
  can see (the block's own code and anything it computes) to an arbitrary host.
- It can use WebRTC (STUN) and DNS prefetch, which the CSP `connect-src` does not
  govern.
- Scripts and styles load from jsdelivr, unpkg and cdnjs; fonts from Google
  Fonts; `connect-src` is `https://cdn.jsdelivr.net` only. Images and media are
  limited to `data:` and `blob:`. These limits stop fetch, image and form
  exfiltration, not navigation or WebRTC.
- The code runs on the page's main thread, so a synchronous endless loop cannot
  be interrupted from inside; the user closes or reloads the frame.
- The sandbox page holds nothing secret, so what can leak is the model's own
  code and whatever it computes, not the user's credentials or chat.

## Python

Python runs in Pyodide 314.0.8 (pinned in `sandbox.html`), loaded from
`https://cdn.jsdelivr.net/pyodide/v314.0.8/full/`. The first run downloads about
10 MB (more with packages such as matplotlib); an offline or air-gapped server
cannot run Python previews. `matplotlib` figures are rendered with the AGG
backend and shown as PNG images when `plt.show()` is called.

`pyodide.js` is loaded with Subresource Integrity (`integrity="sha384-0Tw0jFeRF+UzB1HbzjzDi5ZNMyMclQPHmYkEquv9V+lAj/rZBHxu1c35Uq28kDPo"`,
`crossorigin="anonymous"`), computed as `openssl dgst -sha384 -binary pyodide.js | openssl base64 -A`
on the file downloaded from the URL above (two downloads gave the same hash).
The files it then loads (`pyodide.asm.js`, the wasm, `python_stdlib.zip`, the lock
file and packages) are fetched by the Pyodide loader and cannot carry SRI here.
Bumping the version means recomputing the hash.

## Protocol

parent to frame: `{type:'sonder-preview-run', lang:'html'|'svg'|'js'|'python', code:string}`
(aliases `htm`, `xhtml`, `javascript`, `mjs`, `py`, `python3` are accepted).

frame to parent: `{type:'sonder-preview-ready'}`,
`{type:'sonder-preview-size', height:int}`, `{type:'sonder-preview-error', message:string}`,
`{type:'sonder-preview-wheel', dy:number}`.

`sonder-preview-wheel` exists because a mouse wheel or key over an iframe goes to the
iframe's document and never reaches Flutter: once the frame's own scroll hits its end
(or it has none), nothing would chain to the chat and the chat would stop scrolling while
the pointer or focus is over the frame. The page's trusted `wheel` events and
the keys ArrowUp/ArrowDown (40 px), PageUp/PageDown and Space (7/8 of the frame height)
are forwarded only when neither the event target's scroll chain nor the document can
scroll further in that direction (read when the event is dispatched, before the browser
scrolls; a root with `overflow:hidden` does not count as scrollable), and only if the
page did not call `preventDefault()`. That last check is made in a zero-delay timeout
after dispatch has finished, because the sandbox's listener is added before the run's
code, so it fires first and could not see a later listener's `preventDefault()` at
dispatch time. Keys are ignored for typing targets (input, textarea, select,
contenteditable, found through shadow roots with `composedPath()`), and Space is also
left alone on elements where it has its own meaning (buttons, `summary`, and media with
controls); links with `href` are excluded too, so the run's page handles them (browsers
scroll on Space over a focused link). The scroll-chain check walks out of shadow roots
through their hosts. `deltaY` is normalised to pixels (line x16, page x frame
height); the parent clamps `dy` to +-1000 and, subject to the on-screen rule above,
scrolls the nearest vertical scrollable, so the transcript's detach and "Latest" logic
sees an upward scroll.
